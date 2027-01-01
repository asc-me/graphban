"""The subagents of a block (GRPH-2838, GRPH-P141 "Subagents").

A block parent hands pieces out with `gbfleet piece run`, typed in the block's worktree.
This module is that command. For each piece it starts ONE subagent: a vendor process of its
own, in the block's worktree, on the lane the drain mapped for the piece's tier. That is
tier cheap unless the record or the parent marks the piece higher.

What it holds to, in the order the PRD states them:

1. The subagent is given its piece and nothing else: the job, its paths, the block's
   acceptance clauses, the parent's notes and the code-graph neighbours to read. It has no
   seat, so it cannot register, claim or sign anything.
2. Pieces whose touchpoints do not collide run at the same time; pieces that collide run
   one after another, in the block's order. The check is `touchpoints.collide`, the fleet's
   mirror of the rule `collision_clusters` keeps items apart with.
3. A file changed outside the running pieces' paths stops the subagents running at that
   moment, and each stopped piece goes back to the parent. The comparison is the PR gate's
   (`touchpoints.gate_missing`), by file, as that gate is.
4. A piece is recorded as finished by the commit this command makes for it, which ends with
   the block's `Block-Piece` line. It is made only for a piece whose subagent reported
   `done` and stayed inside its paths, so a stopped or failed piece is never marked done.

One worktree is shared, so a change is attributed by PATH, not by process. Two things
follow, and both are said to the parent rather than hidden:

- A path outside every running piece cannot be pinned on one of several subagents. All of
  them are stopped. With one running, it is exact.
- An edit the parent makes while this runs is counted the same way. The parent waits.

Nothing here reads the ledger: the supervisor writes the block, the lanes and the cap into
the worktree's git directory when it starts the parent (`write`), because a child's shell
has no credential to read an item with. The directory is outside the working tree, so
nothing in it is ever staged, salvaged or measured.
"""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, TextIO

from . import block as block_mod
from . import touchpoints as tp_mod
from .block import Block, Piece

#: The directory under the worktree's git directory, and the file `write` leaves in it.
STATE = "gbfleet-pieces"
HANDOUT = "block.json"
#: Beside the handout: one JSON line when a subagent starts and one when it ends (GRPH-2840).
JOURNAL = "attempts.jsonl"
#: Under the state directory: one directory per piece, for its brief, logs and report. Its
#: own directory, so a piece whose id is the handout's name does not land on the handout.
LOGS = "pieces"
#: Every tier a piece's subagent can run at, lowest first.
TIERS = (block_mod.PIECE_TIER, *block_mod.PARENT_TIERS)
#: The adapters a subagent can run on. Each writes its MCP config to a private temp file
#: and reads nothing else from it, so it starts with no ledger access and leaves the
#: parent's own seat alone. Not here, by name: `cursor-agent`, `grok` and `agy` keep the
#: seat at one fixed path inside the worktree, which the parent's seat already occupies;
#: `gbagent` registers on a seat before it does anything; `codex` and `dsh` carry the
#: ledger's address in arguments this module does not rewrite.
SEATLESS = ("claude", "qwen-code")
#: Subagents running at once when the drain set no cap (`--subagents`).
CONCURRENT = 3
#: Seconds one subagent may run. A piece is one job and at most three files.
WALL_CLOCK = 1800.0
POLL = 2.0
#: Seconds a stopped subagent gets to exit before it is killed.
GRACE = 10.0

RUNNING = "running"
DONE = "done"
RETURNED = "returned"
REFUSED = "refused"


class PiecesError(ValueError):
    """`gbfleet piece` cannot do what was asked, and the message says why."""


@dataclass(frozen=True)
class Lane:
    tier: str
    adapter: str
    model: str = ""
    effort: str = ""

    def said(self) -> str:
        return self.adapter + (f":{self.model}" if self.model else "") + (
            f"@{self.effort}" if self.effort else "")


@dataclass(frozen=True)
class Handout:
    """What the supervisor left for `gbfleet piece`: the block, and where a subagent runs."""

    item: str
    block: Block
    lanes: tuple[Lane, ...] = ()
    #: The drain's `--subagents`, or None when it set none.
    subagents: int | None = None
    #: The pieces the branch recorded as finished when this parent started.
    done: tuple[str, ...] = ()

    def lane(self, tier: str) -> Lane | None:
        return next((lane for lane in self.lanes if lane.tier == tier), None)

    def cap(self) -> int:
        return CONCURRENT if self.subagents is None else max(self.subagents, 0)


@dataclass
class Result:
    piece: str
    state: str
    tier: str = ""
    lane: str = ""
    #: Why a piece came back or was refused. Empty for a finished one.
    reason: str = ""
    commit: str = ""
    #: The piece's own files this run changed: committed when `done`, left in the tree
    #: uncommitted when `returned`.
    files: list[str] = field(default_factory=list)
    #: Files changed outside the piece's paths while it ran.
    outside: list[str] = field(default_factory=list)
    #: The other pieces running when `outside` changed. Non-empty means the edit could not
    #: be pinned on this piece alone.
    beside: list[str] = field(default_factory=list)
    log: str = ""


# ---- the handout ---------------------------------------------------------------------------

def _git(worktree: Path | str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "core.quotepath=false", *args], cwd=str(worktree),
                          capture_output=True, text=True, encoding="utf-8", errors="replace")


def state_dir(worktree: Path | str) -> Path:
    """`<git dir>/gbfleet-pieces` for the checkout at `worktree`. Raises `PiecesError`."""
    try:
        got = _git(worktree, "rev-parse", "--absolute-git-dir")
    except OSError as exc:
        raise PiecesError(f"git could not be run in {worktree}: {exc}") from exc
    where = got.stdout.strip()
    if got.returncode != 0 or not where:
        raise PiecesError(f"{worktree} is not a git checkout: {got.stderr.strip()}")
    return Path(where) / STATE


def write(worktree: Path | str, item: str, block: Block, lanes=(),
          subagents: int | None = None) -> Path:
    """Leave the block for `gbfleet piece` to read. `lanes` are `(tier, adapter, model,
    effort)`. Called by the supervisor before the parent starts; raises `PiecesError`."""
    where = state_dir(worktree)
    doc = {
        "item": item, "block": block_mod.record(block), "subagents": subagents,
        "lanes": {str(t): {"adapter": str(a), "model": str(m or ""), "effort": str(e or "")}
                  for t, a, m, e in lanes},
        "done": list(block_mod.done_pieces(worktree, item, block) or ()),
    }
    try:
        where.mkdir(parents=True, exist_ok=True)
        (where / HANDOUT).write_text(json.dumps(doc, indent=1), encoding="utf-8")
    except OSError as exc:
        raise PiecesError(f"could not write {where / HANDOUT}: {exc}") from exc
    return where / HANDOUT


def clear(worktree: Path | str) -> bool:
    """Take away a handout left in this checkout by an earlier item. True when one was there.

    A slot's worktree is used again for the next item, and the handout is beside the
    checkout, not in it, so nothing else removes it. Raises `PiecesError` when it is there
    and cannot be removed. A directory that is no git checkout has none to read either.
    """
    try:
        path = state_dir(worktree) / HANDOUT
    except PiecesError:
        return False
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise PiecesError(f"could not remove {path}: {exc}") from exc
    return True


def read(worktree: Path | str) -> Handout:
    """The handout the supervisor left in this checkout. Raises `PiecesError` when there is
    none or it cannot be read: neither is "a block with no pieces"."""
    path = state_dir(worktree) / HANDOUT
    if not path.is_file():
        raise PiecesError(
            f"no block was handed to this checkout ({path} is missing). `gbfleet piece` "
            "runs in the worktree a drain started a block parent in")
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        block = block_mod.parse(doc.get("block"))
        lanes = tuple(Lane(tier=str(tier), adapter=str(spec["adapter"]),
                           model=str(spec.get("model") or ""),
                           effort=str(spec.get("effort") or ""))
                      for tier, spec in (doc.get("lanes") or {}).items())
        cap = doc.get("subagents")
        item = str(doc.get("item") or "")
        done = tuple(str(p) for p in doc.get("done") or ())
    except (OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
        raise PiecesError(f"{path} cannot be read: {exc}") from exc
    if block is None or not item:
        raise PiecesError(f"{path} names no item or holds fewer than two pieces")
    return Handout(item=item, block=block, lanes=lanes, done=done,
                   subagents=cap if isinstance(cap, int) and not isinstance(cap, bool) else None)


# ---- the journal ---------------------------------------------------------------------------

def _journal(state: Path, entry: dict) -> None:
    """Append one line. An unwritable journal loses a measurement, not the piece."""
    try:
        with open(state / JOURNAL, "a", encoding="utf-8") as out:
            out.write(json.dumps(entry) + "\n")
    except OSError as exc:
        print(f"gbfleet piece: this attempt is not recorded: {exc}", file=sys.stderr)


def journalled(worktree: Path | str, item: str) -> list[dict]:
    """The attempts at `item`'s pieces made in this checkout, oldest first, each as its latest
    line left it. The file outlives the item in a reused slot, so other items' are skipped."""
    try:
        text = (state_dir(worktree) / JOURNAL).read_text(encoding="utf-8", errors="replace")
    except (PiecesError, OSError):
        return []
    found: dict[str, dict] = {}
    for line in text.splitlines():
        try:
            entry = json.loads(line)
            if entry.pop("item") == item:
                found.setdefault(str(entry["id"]), {}).update(entry)
        except (ValueError, KeyError, AttributeError, TypeError):
            continue  # a line cut short by a stop
    return [one for one in found.values() if one.get("piece") and one.get("state")]


def _started(state: Path, item: str, piece: Piece, tier: str, lane: Lane) -> str:
    from . import matrix

    attempt = f"{piece.id[:40]}-{uuid.uuid4().hex[:12]}"
    _journal(state, {
        "item": item, "id": attempt, "piece": piece.id, "by": "subagent", "state": RUNNING,
        "tier": tier, "adapter": lane.adapter, "vendor": matrix.vendor_of(lane.adapter, model=lane.model or ""),
        "model": lane.model or None, "started": time.time()})
    return attempt


def _ended(state: Path, item: str, one: "_Running", result: "Result", seconds: float,
           attributed: bool) -> None:
    """Journal how an attempt ended, with what its vendor's own record says it cost. A
    subagent stopped before it printed one reported no tokens, which is not zero tokens."""
    from . import adapters

    try:
        said = (one.logs / "stdout.log").read_text(encoding="utf-8", errors="replace")
    except OSError:
        said = ""
    facts = adapters.result_facts(one.lane.adapter, said)
    entry = {"item": item, "id": one.attempt, "state": result.state,
             "reason": result.reason or None, "commit": result.commit or None,
             "seconds": int(seconds), "attributed": attributed,
             "tokens_in": facts.get("tokens_in"), "tokens_out": facts.get("tokens_out")}
    if not one.lane.model and facts.get("model"):
        entry["model"] = facts["model"]
    _journal(state, entry)


def lanes_for(tiers, resolve=None) -> tuple:
    """`(tier, adapter, model, effort)` for each tier this run can start a piece's subagent
    on, lowest first. What the drain puts on a block parent's seat.

    A `--tier` lane is used as given. For a tier with no flag, `resolve(tier)` answers
    `(adapter, model, effort)` or None. A tier nothing answers for is left out, and a piece
    at that tier is then refused by name rather than run on another one.
    """
    out = []
    for tier in TIERS:
        lane = (tiers.lanes if tiers is not None else {}).get(tier)
        if lane is not None:
            out.append((tier, lane.adapter, lane.model, lane.effort))
            continue
        got = resolve(tier) if resolve is not None else None
        if got is not None and got[0]:
            out.append((tier, str(got[0]), str(got[1] or ""), str(got[2] or "")))
    return tuple(out)


# ---- order and tier ------------------------------------------------------------------------

def collide(a: Piece, b: Piece) -> bool:
    """Whether two pieces may not run at the same time. The rule that keeps items apart."""
    return bool(tp_mod.collide(list(a.touchpoints), list(b.touchpoints)))


def startable(waiting: list[Piece], running: list[Piece], room: int) -> list[Piece]:
    """The waiting pieces that may start now, at most `room` of them.

    A piece starts when it collides with nothing running and with nothing waiting ahead of
    it. The second half is what makes two pieces that share a symbol run in the block's
    order: the later one waits for the earlier one even while the earlier one itself waits.
    """
    out: list[Piece] = []
    ahead = list(running)
    for piece in waiting:
        if len(out) < room and not any(collide(piece, other) for other in ahead):
            out.append(piece)
        ahead.append(piece)
    return out


def waves(pieces: list[Piece]) -> list[list[Piece]]:
    """`pieces` as the groups that run together when nothing limits how many run at once.
    For showing the parent the order; `run` decides from `startable` as subagents exit."""
    out: list[list[Piece]] = []
    for piece in pieces:
        last = max((n for n, wave in enumerate(out) if any(collide(piece, q) for q in wave)),
                   default=-1)
        if last + 1 == len(out):
            out.append([])
        out[last + 1].append(piece)
    return out


def tier_of(piece: Piece, marks: dict[str, str] | None = None) -> str:
    """The tier this piece's subagent runs at: the parent's mark, else the record's, else
    cheap."""
    return (marks or {}).get(piece.id) or piece.tier or block_mod.PIECE_TIER


def widened(piece: Piece, more: dict[str, list[str]] | None) -> Piece:
    extra = [t for t in (more or {}).get(piece.id, []) if t not in piece.touchpoints]
    return replace(piece, touchpoints=(*piece.touchpoints, *extra)) if extra else piece


def files_of(piece: Piece) -> list[str]:
    """The piece's paths with any `::symbol` dropped: the gate is by file."""
    return list(dict.fromkeys(t.split("::", 1)[0].strip() for t in piece.touchpoints))


def outside(paths: list[str], piece: Piece) -> list[str]:
    """The `paths` this piece may not have changed. The PR gate's own comparison, generated
    files let through as it lets them, against this piece's files instead of the item's."""
    from .supervisor import is_generated

    files = files_of(piece)
    if not files:
        # `undeclared` reads "declared nothing" as "nothing to compare". Here it is a piece
        # with no path, which may change nothing.
        return sorted(paths)
    return tp_mod.gate_missing(paths, files, ignore=is_generated)


# ---- the brief -----------------------------------------------------------------------------

def clauses_for(block: Block, piece: Piece) -> list[str]:
    """The block's clauses this piece's job names, or every clause when it names none."""
    named = [c for c in block.clauses if c and c in piece.job]
    return named or list(block.clauses)


def brief(handout: Handout, piece: Piece, *, result: Path, notes: str = "") -> str:
    """What one subagent is told. Everything it needs is here, because it can ask nobody."""
    lines = [
        f"You are a subagent building ONE piece of {handout.item}, a block of work another "
        "agent (the block parent) holds. You work in the current directory, which is the "
        "block's worktree, on its branch. Other subagents may be working in it at the same "
        "time on other files.",
        "",
        f"Your piece is {piece.id}: {piece.job}",
        "",
        "You may create, edit or delete ONLY these files. `file::name` names the symbol in "
        "that file your piece is about:",
        *[f"- {t}" for t in piece.touchpoints],
    ]
    if piece.check:
        lines += ["", f"Your piece is finished when its check passes: {piece.check}."]
    said = clauses_for(handout.block, piece)
    if said:
        lines += ["", "The acceptance clauses of the block this piece serves:",
                  *[f"- {c}" for c in said]]
    if notes.strip():
        lines += ["", "Notes from the block parent:", notes.strip()]
    if piece.neighbours:
        more = (f" ({piece.neighbours_omitted} more not listed)"
                if piece.neighbours_omitted else "")
        lines += ["", "Code your piece touches, to READ ONLY" + more + ":",
                  *[f"- {n}" for n in piece.neighbours]]
    lines += [
        "",
        "Rules:",
        "- Change no file outside the list above, and create no scratch files in this "
        "directory. A change anywhere else stops you and hands the piece back.",
        "- If another file has to change for your piece to work, do NOT change it. Stop, "
        "and report which file and why.",
        "- Do not run `git add`, `git commit`, `git stash`, `git checkout` or `git reset`. "
        "Your files are committed for you when you report `done`.",
        "- Do not register with any tracker, claim anything, push, or open a pull request.",
        "",
        "When you stop, report by writing ONE line to this file (it is outside the "
        "worktree and is not one of your files):",
        f"  {result}",
        "- `done` when the piece is built and its check passes.",
        "- `stopped: <the file that must change, or what blocked you>` otherwise.",
        "Then exit. A piece that reports nothing is treated as not finished.",
    ]
    return "\n".join(lines) + "\n"


# ---- what changed --------------------------------------------------------------------------

def _hash(worktree: Path, rel: str) -> str:
    """The content at `rel` now, as a digest. `-` when there is no such file."""
    path = worktree / rel
    try:
        if path.is_symlink():
            return "link:" + str(path.readlink())
        if not path.is_file():
            return "-"
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return "?"


def _differs(worktree: Path, base: str) -> list[str] | None:
    """Every path whose content differs from commit `base`, or is untracked. None when git
    did not answer, which is not "nothing changed"."""
    names = _git(worktree, "diff", "--name-only", "--no-renames", base)
    other = _git(worktree, "ls-files", "--others", "--exclude-standard")
    if names.returncode != 0 or other.returncode != 0:
        return None
    return sorted({line for out in (names.stdout, other.stdout)
                   for line in out.splitlines() if line.strip()})


class Watch:
    """The worktree as it was when the run began, and which later changes are accounted for.

    `fresh()` is the paths whose content has changed since the run began and since they
    were last accounted for. A path is accounted for once it is committed for a piece, left
    behind by a returned piece, or reported as outside every running piece.
    """

    def __init__(self, worktree: Path) -> None:
        self.worktree = worktree
        head = _git(worktree, "rev-parse", "HEAD")
        if head.returncode != 0:
            raise PiecesError(f"{worktree}: no commit to measure from: {head.stderr.strip()}")
        self.base = head.stdout.strip()
        dirty = _differs(worktree, self.base)
        if dirty is None:
            raise PiecesError(f"{worktree}: git could not list what is already changed")
        self.seen = {p: _hash(worktree, p) for p in dirty}
        #: Every path that differed from `base` at the last reading.
        self.now: list[str] = dirty

    def fresh(self) -> list[str] | None:
        now = _differs(self.worktree, self.base)
        if now is None:
            return None
        self.now = now
        # A path that left the diff went back to its `base` content.
        for gone in [p for p in self.seen if p not in now]:
            del self.seen[gone]
        return [p for p in now if self.seen.get(p) != _hash(self.worktree, p)]

    def account(self, paths) -> None:
        for p in paths:
            self.seen[p] = _hash(self.worktree, p)


# ---- starting a subagent -------------------------------------------------------------------

#: `(lane, instruction file, log directory) -> the started process`.
Start = Callable[[Lane, Path, Path], subprocess.Popen]


def adapter_start(worktree: Path, branch: str) -> Start:
    """Start a subagent as the lane's vendor CLI, with no seat.

    Not `spawn.spawn`: that puts a child in its own session, and a subagent has to die with
    the parent. It stays in this process's group, so whatever stops the parent's tree stops
    it. The shim on the parent's PATH is inherited with the rest of the environment.
    """
    def start(lane: Lane, instruction: Path, logs: Path) -> subprocess.Popen:
        from . import adapters
        from . import seat as seat_mod
        from .spawn import inherited_environment
        from .worktree import Worktree

        if lane.adapter not in SEATLESS:
            raise PiecesError(
                f"a subagent cannot run on {lane.adapter!r}: it has no way to start "
                f"without a seat of its own in this worktree (it can on: {', '.join(SEATLESS)})")
        tuning = adapters.Tuning(effort=lane.effort)
        try:
            found = adapters.resolve(lane.adapter, model=lane.model, tuning=tuning)
            adapters.checked_tuning(found.adapter, tuning)
        except adapters.AdapterError as exc:
            raise PiecesError(str(exc)) from exc
        launch = found.adapter.launch(
            seat_mod.Seat(code="", server_url="", api_key=""),
            Worktree(path=worktree, branch=branch, repo=worktree),
            instruction, found.binary, lane.model, tuning)
        opened: list = []
        try:
            # No server at all: the adapter's own config would name the ledger with no key.
            seat_mod.write(launch.seat_path, {"mcpServers": {}}, launch.seat_format)
            stdin = subprocess.DEVNULL
            if launch.stdin_file:
                stdin = open(launch.stdin_file, "rb")
                opened.append(stdin)
            opened += [open(logs / "stdout.log", "wb"), open(logs / "stderr.log", "wb")]
            return subprocess.Popen(
                launch.argv, cwd=str(worktree), env=inherited_environment(launch),
                stdin=stdin, stdout=opened[-2], stderr=opened[-1])
        except OSError as exc:
            raise PiecesError(f"could not start {launch.argv[0]!r}: {exc}") from exc
        finally:
            # The subagent has its own copies. This command keeps none open.
            for handle in opened:
                handle.close()

    return start


def _stop(process: subprocess.Popen, grace: float = GRACE) -> None:
    """Stop one subagent. The process, not a tree: it shares this command's group, so a
    group signal would stop every other subagent and this command with it. A helper the
    vendor CLI left running is not reached."""
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=grace)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    except OSError:
        pass


# ---- the run -------------------------------------------------------------------------------

@dataclass
class _Running:
    piece: Piece
    tier: str
    lane: Lane
    process: subprocess.Popen
    result: Path
    logs: Path
    started: float
    #: Its id in the journal.
    attempt: str = ""
    #: Its own files seen changed while it ran, and the ones already uncommitted when it
    #: started: an earlier attempt's or the parent's edits in this piece's files are this
    #: piece's work. Kept from reading to reading: a file two pieces share stops being
    #: fresh once the first one's commit takes it.
    touched: set = field(default_factory=set)
    #: Files outside its paths that changed while it ran, and who else was running then.
    outside: list[str] = field(default_factory=list)
    beside: list[str] = field(default_factory=list)


def _reported(path: Path) -> str:
    """The subagent's one line, or "" when it wrote none."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return next((line.strip() for line in text.splitlines() if line.strip()), "")


def _commit(worktree: Path, handout: Handout, one: _Running, files: list[str]) -> tuple[str, str]:
    """`(sha, "")` for the commit that records this piece finished, or `("", why not)`.

    Only this piece's files, whatever else is staged or changed beside them. When another
    piece's commit already took a file the two share, there may be nothing left to commit:
    the commit is then empty and still carries the line, because the line is the record.
    """
    added = _git(worktree, "add", "-A", "--", *files)
    if added.returncode != 0:
        return "", f"its files could not be staged: {added.stderr.strip()}"
    job = one.piece.job if len(one.piece.job) <= 60 else one.piece.job[:57] + "..."
    message = (f"{handout.item} {one.piece.id}: {job}\n\n"
               f"Built by a subagent at tier {one.tier} ({one.lane.said()}).\n\n"
               f"{block_mod.TRAILER}: {handout.item}/{one.piece.id}\n")
    made = _git(worktree, "commit", "-q", "--allow-empty", "--only", "-m", message,
                "--", *files)
    if made.returncode != 0:
        return "", f"its files could not be committed: {(made.stderr or made.stdout).strip()}"
    return _git(worktree, "rev-parse", "HEAD").stdout.strip(), ""


def select(handout: Handout, done: tuple[str, ...],
           ids: list[str]) -> tuple[list[Piece], list[Result]]:
    """`(the pieces to hand out, the ones refused by name)` for what the parent asked for.

    With no ids: every piece that may go to a subagent and is not done. A named piece that
    is the parent's, done, or not in the block is refused, each with its reason.
    """
    by_id = {p.id: p for p in handout.block.pieces}
    refused: list[Result] = []
    for pid in ids:
        if pid not in by_id:
            refused.append(Result(pid, REFUSED, reason=f"{handout.item} has no piece {pid}"))
        elif pid in done:
            refused.append(Result(pid, REFUSED, reason="the branch already records it done"))
        elif by_id[pid].owner != "subagent":
            refused.append(Result(pid, REFUSED, reason=(
                "it is the parent's: a piece with no named check or no placed path is "
                "not handed to a subagent")))
    bad = {r.piece for r in refused}
    wanted = [p for p in handout.block.pieces
              if p.owner == "subagent" and p.id not in done and p.id not in bad
              and (not ids or p.id in ids)]
    return wanted, refused


def run(handout: Handout, worktree: Path | str, pieces: list[Piece], *, start: Start,
        marks: dict[str, str] | None = None, notes: dict[str, str] | None = None,
        cap: int | None = None, wall_clock: float = WALL_CLOCK, poll: float = POLL,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        say: Callable[[str], None] | None = None) -> list[Result]:
    """Hand `pieces` out and wait for every one to finish or come back.

    Returns one `Result` per piece, in the order they ended. Every subagent this started is
    stopped before it returns, however it leaves.
    """
    worktree = Path(worktree)
    say = say or (lambda _line: None)
    room = handout.cap() if cap is None else cap
    if room < 1:
        raise PiecesError("this run allows no subagents (--subagents 0): every piece is "
                          "the parent's")
    state = state_dir(worktree)
    watch = Watch(worktree)
    waiting = list(pieces)
    running: list[_Running] = []
    results: list[Result] = []

    def begin(piece: Piece) -> None:
        tier = tier_of(piece, marks)
        lane = handout.lane(tier)
        if lane is None:
            results.append(Result(piece.id, REFUSED, tier=tier, reason=(
                f"no lane at tier {tier} on this run (the drain maps one with "
                f"--tier {tier}=<adapter>[:<model>]); the piece is the parent's")))
            return
        logs = state / LOGS / piece.id
        result = logs / "result"
        instruction = logs / "instruction.md"
        try:
            try:
                logs.mkdir(parents=True, exist_ok=True)
                result.unlink(missing_ok=True)
                instruction.write_text(
                    brief(handout, piece, result=result,
                          notes=(notes or {}).get(piece.id, "")), encoding="utf-8")
            except OSError as exc:
                raise PiecesError(f"its brief could not be written in {logs}: {exc}") from exc
            process = start(lane, instruction, logs)
        except PiecesError as exc:
            results.append(Result(piece.id, REFUSED, tier=tier, lane=lane.said(),
                                  reason=str(exc)))
            return
        left = _differs(worktree, "HEAD") or []
        running.append(_Running(piece, tier, lane, process, result, logs, clock(),
                                attempt=_started(state, handout.item, piece, tier, lane),
                                touched={p for p in left if not outside([p], piece)}))
        say(f"{piece.id}: started at tier {tier} ({lane.said()}), log {logs}")

    def own(one: _Running) -> list[str]:
        """The piece's own files this run changed and that still differ from the start."""
        return sorted(p for p in one.touched if p in watch.now)

    def end(one: _Running, why: str, attributed: bool = True) -> None:
        """Record a piece that came back, leaving what it changed in the tree. `attributed`
        is false when the reason says nothing about the model that ran it."""
        _stop(one.process)
        mine = own(one)
        watch.account(mine)
        results.append(Result(one.piece.id, RETURNED, tier=one.tier, lane=one.lane.said(),
                              reason=why, files=mine, outside=sorted(one.outside),
                              beside=sorted(one.beside), log=str(one.logs)))
        _ended(state, handout.item, one, results[-1], clock() - one.started, attributed)
        running.remove(one)

    try:
        while waiting or running:
            for piece in startable(waiting, [r.piece for r in running], room - len(running)):
                waiting.remove(piece)
                begin(piece)
            if not running:
                continue
            sleep(poll)
            # Read who has exited BEFORE the tree, so a subagent that changed a file and
            # then exited is still running for this reading and answers for the change.
            exited = [r for r in running if r.process.poll() is not None]
            fresh = watch.fresh()
            if fresh is None:
                for one in list(running):
                    end(one, "git could not say what changed, so nothing it did could be "
                             "checked against its paths", attributed=False)
                continue
            for one in running:
                one.touched.update(p for p in fresh if not outside([p], one.piece))
            stray = [p for p in fresh if all(outside([p], r.piece) for r in running)]
            if stray:
                # Accounted for once reported, so it is not held against a later piece.
                watch.account(stray)
                for one in running:
                    one.outside = stray
                    one.beside = [r.piece.id for r in running if r is not one]
                for one in list(running):
                    alone = "" if not one.beside else (
                        f" ({', '.join([one.piece.id, *one.beside])} were running; one "
                        "worktree cannot say which of them did it)")
                    end(one, "a file outside its paths was changed: "
                             + ", ".join(stray) + alone, attributed=not one.beside)
                continue
            for one in exited:
                code = one.process.returncode
                said = _reported(one.result)
                mine = own(one)
                if said.lower().rstrip(". ") != DONE:
                    end(one, said or f"it exited {code} without reporting")
                elif code != 0:
                    end(one, f"it reported done and exited {code}")
                elif not mine:
                    end(one, "it reported done and changed none of its files")
                else:
                    # A file two pieces share goes into the first one's commit as it is
                    # now. The branch is not gated between pieces, only at its head.
                    sha, why = _commit(worktree, handout, one, mine)
                    if not sha:
                        end(one, why, attributed=False)
                        continue
                    watch.account(mine)
                    results.append(Result(one.piece.id, DONE, tier=one.tier,
                                          lane=one.lane.said(), commit=sha, files=mine,
                                          log=str(one.logs)))
                    _ended(state, handout.item, one, results[-1], clock() - one.started, True)
                    running.remove(one)
            for one in [r for r in running if clock() - r.started > wall_clock]:
                end(one, f"it ran past {wall_clock:.0f}s and was stopped")
    finally:
        for one in running:
            _stop(one.process)
        for one in list(running):
            # Only when this command is itself leaving early.
            end(one, "`gbfleet piece run` stopped before it finished", attributed=False)
    return results


# ---- what the parent reads -----------------------------------------------------------------

def plan_text(handout: Handout, done: tuple[str, ...] | None,
              marks: dict[str, str] | None = None) -> str:
    """The order `gbfleet piece run` would take, and what it would leave with the parent."""
    finished = done or ()
    todo = [p for p in handout.block.pieces if p.owner == "subagent" and p.id not in finished]
    lines = [f"{handout.item}: {len(handout.block.pieces)} pieces, {len(finished)} done"
             + ("" if done is not None else " (the branch could not be read for finished "
                                            "pieces; none is counted done)")]
    for n, wave in enumerate(waves(todo), 1):
        lines.append(f"wave {n}" + (" (at the same time)" if len(wave) > 1 else "") + ":")
        for p in wave:
            tier = tier_of(p, marks)
            lane = handout.lane(tier)
            where = lane.said() if lane else "NO LANE: the piece is yours"
            lines.append(f"- {p.id} at tier {tier} ({where}) [{', '.join(p.touchpoints)}]: "
                         f"{p.job}")
    if not todo:
        lines.append("no piece is waiting for a subagent")
    yours = [p.id for p in handout.block.pieces
             if p.owner != "subagent" and p.id not in finished]
    if yours:
        lines.append("yours: " + ", ".join(yours))
    lines.append(f"at most {handout.cap()} subagent(s) at once")
    return "\n".join(lines)


def result_text(result: Result) -> str:
    """One piece's outcome, as the parent is told it."""
    at = f" at tier {result.tier} ({result.lane})" if result.lane else ""
    if result.state == DONE:
        return (f"{result.piece}: DONE{at}. Commit {result.commit[:12]} holds "
                f"{', '.join(result.files) or 'no file of its own'} and the Block-Piece "
                "line. Run its check before you build on it.")
    if result.state == REFUSED:
        return f"{result.piece}: NOT STARTED. {result.reason.rstrip('. ')}."
    left = (f" Its own edits are in the worktree, uncommitted: {', '.join(result.files)}."
            if result.files else " It left none of its own files changed.")
    return (f"{result.piece}: RETURNED TO YOU{at}. {result.reason.rstrip('. ')}.{left} "
            f"Widen it (--widen {result.piece}=<path>) and run it again, or build it "
            f"yourself. Its log is in {result.log}.")


def report(results: list[Result], out: TextIO | None = None) -> None:
    out = sys.stdout if out is None else out
    for result in results:
        print(result_text(result), file=out)
