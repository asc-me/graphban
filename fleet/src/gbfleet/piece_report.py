"""What became of each piece of a block, told to the drain log and the ledger (GRPH-2840,
GRPH-P141 "Ledger and telemetry").

A block parent's shell has no credential, so nothing in the block's worktree can write the
ledger. Two records there say what happened, and the supervisor, which has a credential,
reads both:

- the journal `gbfleet piece run` keeps beside the handout (`pieces.journal`): one line when
  a subagent starts and one when it ends, with its tier, lane and tokens;
- the `Block-Piece` commits on the branch. One that no journal entry made is the parent's own
  work, or a subagent's from another checkout, which its message says.

`keep` runs on every watch tick, does its reading at most once per lease interval, and says
something only when the reading changed. `final` is the last look, before the reap takes the
worktree away: a subagent still journalled as running then died with its parent. That look
also names each piece meant for a subagent that the parent built with no run (GRPH-3091): in
the ledger's record such a piece reads the same as one that was always the parent's.
"""
from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

from . import block as block_mod
from . import matrix as matrix_mod
from . import observe
from . import pieces as pieces_mod
from .client import ObservationRefused
from .heartbeat import _interval

#: The line `pieces._commit` writes, which is how another checkout's subagent is recognised.
_BUILT = re.compile(r"^Built by a subagent at tier (\w+) \(([^:@)]+)(?::([^@)]+))?(?:@[^)]*)?\)\.$",
                    re.MULTILINE)
#: Statuses a retry cannot change: this server does not take the report, or not from this key.
_STANDING = (400, 401, 403, 404, 422)


def _commits(worktree: Path | str, item: str) -> list[tuple[int, str, str, str]] | None:
    """`(time, sha, piece, message)` per `Block-Piece` commit, oldest first; None when git
    did not answer, which is not "none"."""
    try:
        got = subprocess.run(
            ["git", "log", "--reverse", "-z", "--format=%ct %H%n%B", "--fixed-strings",
             f"--grep={block_mod.TRAILER}: {item}/"],
            cwd=str(worktree), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if got.returncode != 0:
        return None
    line = re.compile(rf"^{re.escape(block_mod.TRAILER)}: {re.escape(item)}/([\w.-]+)[ \t]*$",
                      re.MULTILINE)
    out = []
    for entry in got.stdout.split("\0"):
        head, _, message = entry.strip().partition("\n")
        when, _, sha = head.partition(" ")
        if when.isdigit() and sha:
            out += [(int(when), sha, pid, message) for pid in dict.fromkeys(line.findall(message))]
    return out


def attempts(worktree: Path | str, item: str, *, ended: bool = False) -> list[dict] | None:
    """Every attempt at a piece of `item` this checkout knows of, oldest first, in the shape
    the ledger takes. None when the branch could not be read.

    `ended` says the block parent's process is gone, so nothing is still running.
    """
    commits = _commits(worktree, item)
    if commits is None:
        return None
    found = pieces_mod.journalled(worktree, item)
    if ended:
        for one in found:
            if one["state"] == pieces_mod.RUNNING:
                one.update(state=pieces_mod.RETURNED, attributed=False,
                           reason="its block parent stopped")
    known = {one.get("commit") for one in found}
    for when, sha, pid, message in commits:
        if sha in known:
            continue
        one = {"id": sha, "piece": pid, "by": "parent", "state": pieces_mod.DONE,
               "commit": sha, "started": when}
        built = _BUILT.search(message)
        if built:
            tier, adapter, model = built.groups()
            one.update(by="subagent", tier=tier, adapter=adapter, model=model,
                       vendor=matrix_mod.vendor_of(adapter, model=model))
        found.append(one)
    found.sort(key=lambda one: one.get("started") or 0)
    return [{k: v for k, v in one.items() if k != "started" and v is not None} for one in found]


def standing(block: block_mod.Block, found: list[dict],
             finished: tuple[str, ...] | None = None) -> dict[str, list[str]]:
    """Which pieces are done, running and waiting, in the block's order.

    `finished` is `block.done_pieces`: a piece built once and reopened by a bounce is not in
    it, and waits. None when the branch did not say, and then the attempts decide alone.
    """
    last = {one["piece"]: one["state"] for one in found}
    if finished is not None:
        last = {pid: state for pid, state in last.items()
                if state != pieces_mod.DONE or pid in finished}
    out: dict[str, list[str]] = {"done": [], "running": [], "waiting": []}
    for piece in block.pieces:
        state = last.get(piece.id)
        out[state if state in ("done", "running") else "waiting"].append(piece.id)
    return out


def sentence(item: str, now: dict[str, list[str]]) -> str:
    """`GRPH-7: pieces 1 done (P1), 0 running, 2 waiting (P2, P3)`."""
    return f"{item}: pieces " + ", ".join(
        f"{len(ids)} {state}" + (f" ({', '.join(ids)})" if ids else "")
        for state, ids in now.items())


def _handout(child) -> pieces_mod.Handout | None:
    """The block this child is the parent of, read once: the supervisor wrote it before the
    child started and no other item uses this checkout while it lives."""
    seen = getattr(child, "block_handout", None)
    if seen is None:
        try:
            seen = pieces_mod.read(child.worktree)
        except (pieces_mod.PiecesError, OSError, TypeError, AttributeError):
            seen = False
        child.block_handout = seen
    return seen or None


def _tell(wave, child, client, *, ended: bool) -> None:
    handout = _handout(child)
    if handout is None:
        return
    found = attempts(child.worktree, handout.item, ended=ended)
    if found is None:
        return
    now = standing(handout.block, found, block_mod.done_pieces(
        child.worktree, handout.item, handout.block))
    if now != getattr(child, "pieces_logged", None):
        child.pieces_logged = now
        observe.emit("block_pieces", item=handout.item, branch=child.branch, **now,
                     detail=sentence(handout.item, now))
    if (client is None or not found or found == getattr(child, "pieces_posted", None)
            or getattr(child, "pieces_refused", False)):
        return
    try:
        client.post_observation(item_id=handout.item, kind="pieces", branch=child.branch,
                                pieces=found)
    except Exception as exc:  # noqa: BLE001 — a lost measurement does not stop a wave
        # An older server answers 422 for a kind it does not know. Said once per child.
        if isinstance(exc, ObservationRefused) and exc.status in _STANDING:
            child.pieces_refused = True
        wave.failures.append(f"{handout.item}: its pieces were not recorded ({exc})")
        return
    child.pieces_posted = found


def _tell_kept(wave, child) -> None:
    """One event per piece this parent was told to hand out, built itself and gave to no
    subagent. A report: nothing waits on it.

    A piece finished before this parent started was its predecessor's to answer for, so a
    resumed block does not say it twice.
    """
    handout = _handout(child)
    if handout is None:
        return
    meant = [p.id for p in block_mod.offered(
        handout.block, {lane.tier for lane in handout.lanes}, handout.subagents)
        if p.id not in handout.done]
    if not meant:
        return
    found = attempts(child.worktree, handout.item, ended=True)
    done = block_mod.done_pieces(child.worktree, handout.item, handout.block)
    why = block_mod.kept_reasons(child.worktree, handout.item)
    if found is None or done is None or why is None:
        wave.failures.append(f"{handout.item}: whether its parent kept a piece meant for a "
                             f"subagent could not be read from {child.branch}")
        return
    ran = {one["piece"] for one in found if one["by"] == "subagent"}
    for pid in meant:
        if pid not in done or pid in ran:
            continue
        reason = why.get(pid, "")
        observe.emit("block_piece_kept", item=handout.item, branch=child.branch, piece=pid,
                     reason=reason or None,
                     detail=f"{handout.item}: its parent built {pid} with no subagent run; "
                            + (f"its reason: {reason}" if reason else "no reason was given"))


def keep(wave, children, client, *, now: float | None = None) -> None:
    """Log and post the pieces of every running block parent that is due a look."""
    moment = time.monotonic() if now is None else now
    for child in children:
        if not getattr(child, "running", False) or _handout(child) is None:
            continue
        last = getattr(child, "pieces_read_at", None)
        if last is None or moment - last >= _interval(wave):
            child.pieces_read_at = moment
            _tell(wave, child, client, ended=False)


def final(wave, child, client) -> None:
    """The last look at an exited block parent's pieces, before its worktree is reaped."""
    try:
        _tell(wave, child, client, ended=True)
        _tell_kept(wave, child)
    except Exception as exc:  # noqa: BLE001 — the reap after this must run whatever happens
        wave.failures.append(f"{getattr(child, 'branch', '?')}: its pieces were not read ({exc})")
