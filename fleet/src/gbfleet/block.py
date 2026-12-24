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
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

#: The tiers a block parent may run at, lowest first.
PARENT_TIERS = ("frontier", "s")
#: The tier a piece's subagent runs at when nothing marks it higher (GRPH-2838).
PIECE_TIER = "cheap"
TRAILER = "Block-Piece"
#: Each piece adds this share of an item child's wall clock, up to `WALL_CLOCK_MAX` of them.
WALL_CLOCK_PER_PIECE = 0.5
WALL_CLOCK_MAX = 6.0

_FENCE = re.compile(r"^```block[ \t]*\n(.*?)^```[ \t]*$", re.MULTILINE | re.DOTALL)
_OPEN = re.compile(r"^```block[ \t]*$", re.MULTILINE)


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


def parent_tier(want: str) -> str:
    """`want`, raised to frontier when it is below it."""
    return want if want in PARENT_TIERS else PARENT_TIERS[0]


def done_pieces(tree: Path | str, item: str, block: Block) -> tuple[str, ...] | None:
    """The pieces the checked-out branch records as finished, in the block's order.

    None when git did not answer, which is not "none are done".
    """
    try:
        got = subprocess.run(
            ["git", "log", "--format=%B", "--fixed-strings", f"--grep={TRAILER}: {item}/"],
            cwd=str(tree), capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    if got.returncode != 0:
        return None
    line = re.compile(rf"^{re.escape(TRAILER)}: {re.escape(item)}/([\w.-]+)[ \t]*$",
                      re.MULTILINE)
    said = set(line.findall(got.stdout))
    return tuple(p.id for p in block.pieces if p.id in said)


def _hand_out(lanes: tuple) -> str:
    """How the parent hands a piece out, for the lanes this run has."""
    said = "; ".join(f"{t}={a}" + (f":{m}" if m else "") + (f"@{e}" if e else "")
                     for t, a, m, e in lanes)
    if not said:
        return ("This run mapped no lane for a subagent, so `gbfleet piece run` starts "
                "none and those pieces are yours too.")
    return (
        "Hand pieces out with `gbfleet piece run` (every piece that may go, or the ids you "
        "name), typed in this worktree; `gbfleet piece plan` shows the order first. It "
        "starts one subagent per piece, at tier cheap unless the piece is marked higher "
        "(`--tier <piece>=frontier` marks one), runs pieces whose paths do not collide at "
        "the same time and the others one after another, commits each finished piece "
        "with its `Block-Piece` line, and prints what came back. `--note <piece>='...'` "
        "puts your notes in that subagent's brief. Wait for it, and edit nothing while it "
        "runs: a file changed outside the running pieces' paths stops those subagents and "
        "returns their pieces to you, to widen (`--widen <piece>=<path>`, and declare the "
        "path on the item) or to build yourself. Its subagents are not the vendor "
        f"subagents of your own harness. Lanes on this run: {said}.")


def clause(block: Block, item: str, done: tuple[str, ...] | None,
           subagents: int | None = None, lanes: tuple = ()) -> str:
    """The block parent's paragraph of the instruction.

    `lanes` are the `(tier, adapter, model, effort)` this run can start a piece's subagent
    on (GRPH-2838). With none, the parent is told so: `gbfleet piece run` would refuse.
    """
    hand_out = subagents != 0
    lines = []
    for p in block.pieces:
        state = "DONE" if p.id in (done or ()) else "to do"
        whose = ("may go to a subagent" if p.owner == "subagent" and hand_out else "yours")
        where = f" [{', '.join(p.touchpoints)}]" if p.touchpoints else " [no path placed]"
        if p.tier and p.owner == "subagent" and hand_out:
            whose += f", at tier {p.tier}"
        check = f" Check: {p.check}." if p.check else ""
        lines.append(f"- {p.id} ({state}; {whose}): {p.job}{where}{check}")
    text = (
        f"{item} is a BLOCK of {len(block.pieces)} pieces and you are its block parent: you "
        "hold the whole block, its branch and its worktree, and it ships as one branch and "
        "one review. You decide the order. Build the cross-cutting pieces yourself")
    if hand_out:
        text += ("; a piece marked `may go to a subagent` may be handed to a subagent of "
                 "yours, and you may take back one it failed. A subagent works in this "
                 "worktree and does not register or claim")
        text += ".\n" + _hand_out(lanes).rstrip(".")
    text += (
        ".\nWhen a piece is finished and its check passes, commit it, and end that commit's "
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
    return text + "Pieces:\n" + "\n".join(lines)
