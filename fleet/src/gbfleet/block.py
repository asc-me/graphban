"""A block item, and what its parent child is told (GRPH-2837, GRPH-P141 "The block parent").

A block is one item whose work is cut into pieces. The drain hands the whole item to ONE
child at tier frontier or above: the block parent. It holds the item's claim, reservation,
branch and worktree like any builder; what differs is the tier floor, the wall clock and
the instruction.

The ledger has no block column. The block travels in the item's description, as a fenced
`block` section holding the object decompose proposes:

    ```block
    {"id": "B1", "touchpoints": [...], "clauses": [...], "pieces": [{"id": "P1",
      "job": "...", "touchpoints": ["path::symbol"], "check": {...}, "owner": "parent",
      "neighbours": [...], "tier": "frontier"}]}
    ```

A piece's `tier` is the parent's mark for a subagent above tier cheap (GRPH-2838); left
out, the piece's subagent runs at cheap. `gbfleet.pieces` runs the subagents.

Which pieces are DONE is read from the block's own branch: the commit that finishes a piece
ends with `Block-Piece: <item>/<piece>`. The record is written by the same act that saves
the work, so a parent stopped at any moment leaves both or neither, and the salvage commit
(which carries no such line) never marks a half-built piece as finished.

A bounce names the pieces it sends back on a `Pieces: P2, P4` line of its reason
(GRPH-2839). Before the next parent starts, `reopen` puts an empty commit on the branch with
one `Block-Reopen: <item>/<piece>` line per named piece, and `done_pieces` reads the newest
of a piece's two kinds of line. Every other finished piece stays done.

A parent that builds a piece meant for a subagent says why on a `Block-Piece-Kept:
<item>/<piece> <reason>` line (GRPH-3091). It is reported, and decides nothing.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from dataclasses import dataclass, replace
from pathlib import Path

#: The tiers a block parent may run at, lowest first.
PARENT_TIERS = ("frontier", "s")
#: The tier a piece's subagent runs at when nothing marks it higher (GRPH-2838).
PIECE_TIER = "cheap"
TRAILER = "Block-Piece"
#: The line on which a parent says why it built a piece meant for a subagent (GRPH-3091).
KEPT_TRAILER = "Block-Piece-Kept"
#: The line that takes a finished piece back to unfinished, and the one naming the bounce that
#: did it, so a parent resumed on the same bounce does not reopen what the last one reworked.
REOPEN_TRAILER = "Block-Reopen"
BOUNCE_TRAILER = "Block-Bounce"
#: Each piece adds this share of an item child's wall clock, up to `WALL_CLOCK_MAX` of them.
WALL_CLOCK_PER_PIECE = 0.5
WALL_CLOCK_MAX = 6.0

_FENCE = re.compile(r"^```block[ \t]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
_OPEN = re.compile(r"^```block[ \t]*$", re.MULTILINE)
#: The pieces line of a bounce reason. `backend/app/services/blocks.py` checks the same line
#: when the bounce is made. The two must agree.
_BOUNCED = re.compile(r"^(?:needs_tier=[\w-]+:[ \t]*)?Pieces:[ \t]*(.+)$",
                      re.MULTILINE | re.IGNORECASE)


class BlockUnreadable(ValueError):
    """The item says it is a block and the record cannot be read. Never "a plain item"."""


@dataclass(frozen=True)
class Piece:
    id: str
    job: str
    touchpoints: tuple[str, ...] = ()
    #: `parent` when the piece must not be handed to a subagent.
    owner: str = "parent"
    check: str = ""
    #: The tier the record marks this piece's subagent for, when above `PIECE_TIER`. Empty
    #: is unmarked, which runs at `PIECE_TIER`.
    tier: str = ""
    #: Code-graph neighbours for the piece's brief: context to read, never paths to edit.
    neighbours: tuple[str, ...] = ()
    neighbours_omitted: int = 0


@dataclass(frozen=True)
class Block:
    pieces: tuple[Piece, ...]
    touchpoints: tuple[str, ...] = ()
    #: The block's acceptance clauses, as decompose recorded them.
    clauses: tuple[str, ...] = ()
    #: What the item's last bounce sent back: the pieces it names, and a key for that bounce.
    #: A key with no `bounced` is a send-back that named no piece (red CI, a conflict).
    bounced: tuple[str, ...] = ()
    bounce_key: str = ""

    def wall_clock(self, item_cap: float) -> float:
        """The parent's cap: longer than an item child's, by the number of pieces."""
        return item_cap * min(1 + WALL_CLOCK_PER_PIECE * len(self.pieces), WALL_CLOCK_MAX)


def _strings(value: object, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise BlockUnreadable(f"{what} is not a list of paths")
    return tuple(value)


def _piece(raw: object) -> Piece:
    if not isinstance(raw, dict):
        raise BlockUnreadable("a piece is not an object")
    pid, job = raw.get("id"), raw.get("job")
    # It starts with a letter, digit or underscore: an id is typed as a command argument and
    # names a directory, so `-x` and `..` are not ids.
    if not isinstance(pid, str) or not re.fullmatch(r"\w[\w.-]*", pid):
        raise BlockUnreadable(f"a piece has no usable id ({pid!r})")
    if not isinstance(job, str) or not job.strip():
        raise BlockUnreadable(f"piece {pid} states no job")
    check = raw.get("check")
    said = ""
    if isinstance(check, dict):
        said = " ".join(str(check[k]) for k in ("kind", "path") if check.get(k))
    # Handed out only when the record says so AND names a check and a path to work in.
    handed = raw.get("owner") == "subagent"
    touchpoints = _strings(raw.get("touchpoints"), f"piece {pid}'s touchpoints")
    tier = raw.get("tier")
    if tier in (None, "", PIECE_TIER):
        tier = ""
    elif tier not in PARENT_TIERS:
        # Not read as cheap: a mark nobody can run is not "no mark".
        raise BlockUnreadable(f"piece {pid} is marked for tier {tier!r}, which is not one "
                              f"of {', '.join((PIECE_TIER, *PARENT_TIERS))}")
    omitted = raw.get("neighbours_omitted")
    return Piece(id=pid, job=" ".join(job.split()), touchpoints=touchpoints,
                 owner="subagent" if handed and said and touchpoints else "parent",
                 check=said, tier=tier,
                 neighbours=_strings(raw.get("neighbours"), f"piece {pid}'s neighbours"),
                 neighbours_omitted=omitted if isinstance(omitted, int) and omitted > 0 else 0)


def block_of(details: dict | None) -> Block | None:
    """The block an item's details carry, or None for a plain item.

    A block of one piece is a plain item (P141). Raises `BlockUnreadable` when the section
    is there and is not a block.
    """
    text = str((details or {}).get("description") or "").replace("\r\n", "\n")
    found = _FENCE.findall(text)
    if not found:
        if _OPEN.search(text):
            raise BlockUnreadable("the block section is not closed")
        return None
    if len(found) > 1:
        raise BlockUnreadable(f"{len(found)} block sections; an item is one block")
    try:
        raw = json.loads(found[0])
    except ValueError as exc:
        raise BlockUnreadable(f"the block section is not JSON ({exc})") from exc
    return parse(raw)


def parse(raw: object) -> Block | None:
    """The block a decoded record is, or None when it has fewer than two pieces."""
    listed = raw.get("pieces") if isinstance(raw, dict) else None
    if not isinstance(listed, list) or not listed:
        raise BlockUnreadable("the block section lists no pieces")
    pieces = tuple(_piece(p) for p in listed)
    ids = [p.id for p in pieces]
    if len(set(ids)) != len(ids):
        raise BlockUnreadable("two pieces share an id")
    if len(pieces) < 2:
        return None
    own = _strings(raw.get("touchpoints"), "the block's touchpoints")
    union = dict.fromkeys([*own, *(t for p in pieces for t in p.touchpoints)])
    return Block(pieces=pieces, touchpoints=tuple(union),
                 clauses=_strings(raw.get("clauses"), "the block's clauses"))


def record(block: Block) -> dict:
    """`block` as the record `parse` reads back to an equal block."""
    def check(said: str) -> dict | None:
        kind, _, path = said.partition(" ")
        return {"kind": kind, "path": path or None} if kind else None

    return {
        "touchpoints": list(block.touchpoints), "clauses": list(block.clauses),
        "pieces": [{"id": p.id, "job": p.job, "touchpoints": list(p.touchpoints),
                    "owner": p.owner, "check": check(p.check), "tier": p.tier or None,
                    "neighbours": list(p.neighbours),
                    "neighbours_omitted": p.neighbours_omitted}
                   for p in block.pieces],
    }


def is_block(details: dict | None) -> bool:
    """Whether the item is a block. An unreadable one is: it is not a plain item either."""
    try:
        return block_of(details) is not None
    except BlockUnreadable:
        return True


def bounced_pieces(reason: object, block: Block) -> tuple[str, ...]:
    """The pieces a bounce reason names, in the block's order. () when it names none."""
    said = {t.rstrip(".") for line in _BOUNCED.findall(str(reason or "").replace("\r\n", "\n"))
            for t in re.split(r"[,\s]+", line)}
    return tuple(p.id for p in block.pieces if p.id in said)


def with_bounce(block: Block | None, details: dict | None) -> Block | None:
    """`block` with what the item's last bounce sent back.

    The key covers the reason and how many attempts were bounced, so two bounces with the
    same words are two bounces, and one bounce read by two parents is one.
    """
    reason = str((details or {}).get("bounce_reason") or "").strip()
    if block is None or not reason:
        return block
    brief = (details or {}).get("brief")
    attempts = brief.get("attempts") if isinstance(brief, dict) else None
    count = sum(1 for a in attempts or []
                if isinstance(a, dict) and a.get("outcome") == "bounced")
    key = hashlib.sha256(f"{count}\n{reason}".encode()).hexdigest()[:16]
    return replace(block, bounced=bounced_pieces(reason, block), bounce_key=key)


def parent_tier(want: str) -> str:
    """`want`, raised to frontier when it is below it."""
    return want if want in PARENT_TIERS else PARENT_TIERS[0]


def _trailers(tree: Path | str, item: str, ref: str) -> list[tuple[str, str, str]] | None:
    """`(sha, trailer, value)` for each of this item's lines on `ref`, newest first, or None
    when git did not answer. A bounce line's value is its key; the others' is a piece id."""
    names = (TRAILER, REOPEN_TRAILER, BOUNCE_TRAILER)
    try:
        got = subprocess.run(
            ["git", "log", "--topo-order", "--format=%H%n%B%x00", "--fixed-strings",
             *(f"--grep={name}: {item}/" for name in names), ref, "--"],
            cwd=str(tree), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if got.returncode != 0:
        return None
    line = re.compile(rf"^({'|'.join(names)}): {re.escape(item)}/([\w.-]+)[ \t]*$",
                      re.MULTILINE)
    out = []
    for entry in got.stdout.split("\0"):
        sha, _, message = entry.lstrip("\n").partition("\n")
        out += [(sha, m[1], m[2]) for m in line.finditer(message)]
    return out


def done_pieces(tree: Path | str, item: str, block: Block,
                ref: str = "HEAD") -> tuple[str, ...] | None:
    """The pieces the branch records as finished, in the block's order.

    A piece's newest line decides: one reopened by a bounce is unfinished until a later
    commit finishes it again. None when git did not answer, which is not "none are done".
    """
    rows = _trailers(tree, item, ref)
    if rows is None:
        return None
    newest: dict[str, str] = {}
    for _sha, name, value in rows:
        if name != BOUNCE_TRAILER:
            newest.setdefault(value, name)
    return tuple(p.id for p in block.pieces if newest.get(p.id) == TRAILER)


def piece_commits(tree: Path | str, item: str, block: Block,
                  ref: str = "HEAD") -> dict[str, tuple[str, ...]] | None:
    """The commits that say they finished each piece, oldest first. None when unread."""
    rows = _trailers(tree, item, ref)
    if rows is None:
        return None
    return {p.id: tuple(dict.fromkeys(sha for sha, name, value in reversed(rows)
                                      if name == TRAILER and value == p.id))
            for p in block.pieces}


def unfinished_reason(tree: Path | str, item: str, block: Block, ref: str = "HEAD") -> str:
    """Why this block may not go to review, naming its unfinished pieces, or ""."""
    done = done_pieces(tree, item, block, ref)
    if done is None:
        return f"{item} is a block and its finished pieces could not be read from {ref}"
    missing = [p.id for p in block.pieces if p.id not in done]
    if not missing:
        return ""
    return (f"{item} is a block of {len(block.pieces)} pieces and {', '.join(missing)} "
            f"{'is' if len(missing) == 1 else 'are'} not finished on its branch. A block gets "
            f"one PR and one review, when every piece is done. Finish each, end the commit "
            f"that finishes it with `{TRAILER}: {item}/<piece id>`, then move the item to "
            "review again")


def pieces_line(block: Block, commits: dict[str, tuple[str, ...]]) -> str:
    """The block's pieces with the commits that delivered each, for its reviewer."""
    return "; ".join(
        f"{p.id} ({p.job}): " + (", ".join(c[:12] for c in commits.get(p.id) or ())
                                 or "no commit names it")
        for p in block.pieces)


def reopen(tree: Path | str, item: str, block: Block) -> str:
    """Record on the checked-out branch that the last bounce sent its named pieces back.

    An empty commit, written once per bounce. Returns why it could not be written, or "".
    The branch holds it, so a parent that stops halfway leaves the next one a true list, and
    `gbfleet piece` in the worktree reads the same answer with no credential.
    """
    from .worktree import _identity_env

    if not block.bounced:
        return ""
    rows = _trailers(tree, item, "HEAD")
    if rows is None:
        return "the branch's finished pieces could not be read"
    if any(name == BOUNCE_TRAILER and value == block.bounce_key for _s, name, value in rows):
        return ""
    message = (f"{item}: reopen {', '.join(block.bounced)} after a bounce\n\n"
               + "".join(f"{REOPEN_TRAILER}: {item}/{pid}\n" for pid in block.bounced)
               + f"{BOUNCE_TRAILER}: {item}/{block.bounce_key}\n")
    try:
        got = subprocess.run(
            ["git", "-c", "commit.gpgsign=false", "commit", "--allow-empty", "--only",
             "--no-verify", "-q", "-m", message],
            cwd=str(tree), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60, env=_identity_env(tree))
    except (OSError, subprocess.SubprocessError) as exc:
        return str(exc)
    if got.returncode != 0:
        return (got.stderr or got.stdout or "git commit failed").strip()[:200]
    return ""


def offered(block: Block, tiers, subagents: int | None) -> tuple[Piece, ...]:
    """The pieces this run can give a subagent: the record says so, the run allows subagents,
    and one of its lanes' `tiers` is the piece's. The parent is told to hand these out, and
    `piece_report` compares the same ones with what ran (GRPH-3091)."""
    if subagents == 0:
        return ()
    return tuple(p for p in block.pieces
                 if p.owner == "subagent" and (p.tier or PIECE_TIER) in tiers)


def kept_reasons(tree: Path | str, item: str, ref: str = "HEAD") -> dict[str, str] | None:
    """Why the parent built each piece it kept, from its newest `Block-Piece-Kept` line on
    `ref`. None when git did not answer, which is not "no reason was given"."""
    try:
        got = subprocess.run(
            ["git", "log", "--topo-order", "--format=%B%x00", "--fixed-strings",
             f"--grep={KEPT_TRAILER}: {item}/", ref, "--"],
            cwd=str(tree), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if got.returncode != 0:
        return None
    line = re.compile(rf"^{KEPT_TRAILER}: {re.escape(item)}/([\w.-]+):?[ \t]+(\S.*)$",
                      re.MULTILINE)
    out: dict[str, str] = {}
    for pid, why in line.findall(got.stdout):
        out.setdefault(pid, why.strip())
    return out


def _hand_out(item: str, lanes: tuple) -> str:
    """The parent's step for the pieces it does not build, for the lanes this run has."""
    said = "; ".join(f"{t}={a}" + (f":{m}" if m else "") + (f"@{e}" if e else "")
                     for t, a, m, e in lanes)
    return (
        "The pieces marked `goes to a subagent` are not yours to build first: run "
        "`gbfleet piece run` for them, typed in this worktree, before you build any of them "
        "yourself. When one needs a piece of yours, finish and commit that piece, then run "
        "it. Build a marked piece yourself only when its subagent ran and the piece came "
        "back, or when you have a reason to keep it (it was not started, or its job turned "
        f"out to need yours). State that reason on one line, `{KEPT_TRAILER}: {item}/<piece "
        "id> <reason>`, in the message of the commit that finishes the piece. The drain "
        "logs every marked piece you built with no subagent run, with that reason or that "
        "none was given.\n"
        "`gbfleet piece run` takes every marked piece still to do, or the ids you name; "
        "`gbfleet piece plan` shows the order first. It "
        "starts one subagent per piece, at tier cheap unless the piece is marked higher "
        "(`--tier <piece>=frontier` marks one), runs pieces whose paths do not collide at "
        "the same time and the others one after another, commits each finished piece "
        "with its `Block-Piece` line, and prints what came back. `--note <piece>='...'` "
        "puts your notes in that subagent's brief. Wait for it, and edit nothing while it "
        "runs: a file changed outside the running pieces' paths stops those subagents and "
        "returns their pieces to you, to widen (`--widen <piece>=<path>`, and declare the "
        "path on the item) or to build yourself. A subagent works in this worktree and does "
        "not register or claim. Its subagents are not the vendor "
        f"subagents of your own harness. Lanes on this run: {said}.")


def clause(block: Block, item: str, done: tuple[str, ...] | None,
           subagents: int | None = None, lanes: tuple = ()) -> str:
    """The block parent's paragraph of the instruction.

    `lanes` are the `(tier, adapter, model, effort)` this run can start a piece's subagent
    on (GRPH-2838). A piece with no lane at its tier is the parent's: `gbfleet piece run`
    would refuse it.
    """
    theirs = {p.id for p in offered(block, {lane[0] for lane in lanes}, subagents)}
    to_hand_out = theirs - set(done or ())
    lines = []
    for p in block.pieces:
        state = "DONE" if p.id in (done or ()) else "to do"
        whose = "goes to a subagent" if p.id in theirs else "yours"
        where = f" [{', '.join(p.touchpoints)}]" if p.touchpoints else " [no path placed]"
        if p.tier and p.id in theirs:
            whose += f", at tier {p.tier}"
        check = f" Check: {p.check}." if p.check else ""
        lines.append(f"- {p.id} ({state}; {whose}): {p.job}{where}{check}")
    text = (
        f"{item} is a BLOCK of {len(block.pieces)} pieces and you are its block parent: you "
        "hold the whole block, its branch and its worktree, and it ships as one branch and "
        "one review. You decide the order. Build the pieces marked `yours` yourself.\n")
    if to_hand_out:
        text += _hand_out(item, lanes) + "\n"
    elif subagents != 0 and not lanes:
        text += ("This run mapped no lane for a subagent, so `gbfleet piece run` starts "
                 "none and every piece is yours.\n")
    text += (
        "When a piece is finished and its check passes, commit it, and end that commit's "
        f"message with the line `{TRAILER}: {item}/<piece id>`. That line is the only record "
        "of finished pieces: if you are stopped, the next parent starts from it. Never write "
        "it for a piece that is not finished. Move the item to review only when every piece "
        "is done.\n")
    if done is None:
        text += ("The branch could not be read for finished pieces, so every piece below "
                 f"reads `to do`. Check `git log --grep '{TRAILER}: {item}/'` before "
                 "building any.\n")
    elif done:
        text += (f"An earlier parent finished {', '.join(done)} on this branch. Leave those "
                 "as they are; rework one only when the item's bounce reason names it. A "
                 "piece still `to do` may be partly built in a salvage commit: read the "
                 "branch before you start it.\n")
    if block.bounced and not done:
        text += (f"The last bounce sent back {', '.join(block.bounced)}, and this branch "
                 "records no finished piece, so every piece below is yours to finish.\n")
    elif block.bounced:
        text += (f"The last bounce sent back {', '.join(block.bounced)}. Rework only those"
                 + (" (for one that goes to a subagent, put what the bounce says in its "
                    "`--note`)" if to_hand_out & set(block.bounced) else "")
                 + ", and finish each with its line as before. Do not redo a piece marked DONE: CI and the reviewer judge the "
                 "block's final head, and a piece that breaks there is named in a bounce.\n")
    elif block.bounce_key:
        text += ("The item was sent back and the reason names no piece, so no finished piece "
                 "was reopened. Fix what the reason says on this branch.\n")
    return text + "Pieces:\n" + "\n".join(lines)
